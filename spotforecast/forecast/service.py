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
from spotforecast.models.baselines import known_prices, median_4_weeks, same_hour_last_week
from spotforecast.models.bias import recent_calibration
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
    # Level correction from each model's own recent D+1 errors (models/bias.py); 0 = off.
    level_correction_days: int = 14
    # "shift": subtract the mean recent error; "linear": also rescale (stretches peaks).
    level_correction_mode: str = "linear"
    # Hours over which the error on the last known hours fades out (0 = no anchoring).
    anchor_tau_hours: float = 0.0
    # Start from the last confirmed price, fading over this many hours; 0 = off.
    continuity_tau_hours: float = 0.0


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


def _load(directory: Path, settings: ForecasterSettings) -> WeatherModel | None:
    try:
        model = WeatherModel.load(directory, settings.locations)
    except (ModelError, OSError, ValueError, KeyError) as exc:
        log.warning("skip model %s: %s", directory, exc)
        return None
    model.manifest["_dir"] = str(directory)
    info = directory / RELEASE_INFO
    if info.exists():
        model.manifest["release"] = json.loads(info.read_text(encoding="utf-8"))
    return model


def find_model(settings: ForecasterSettings) -> WeatherModel | None:
    for directory in model_candidates(settings):
        model = _load(directory, settings)
        if model is not None:
            return model
    return None


def find_models(settings: ForecasterSettings) -> list[WeatherModel]:
    """The models to choose from per lead day: the pinned one, else the newest release
    that loads, else every local model that loads (in model_candidates order)."""
    if settings.model_dir:
        model = _load(settings.model_dir, settings)
        return [model] if model else []
    local: list[WeatherModel] = []
    for directory in model_candidates(settings):
        model = _load(directory, settings)
        if model is None:
            continue
        if directory.name.startswith(RELEASE_DIR_PREFIX):
            return [model]
        local.append(model)
    return local


def _regret(model: WeatherModel, offset: int) -> float:
    """The model's own locked-test regret for the lead day (lower is better)."""
    row = ((model.manifest.get("metrics") or {}).get("by_model") or {}).get("weather", {}).get(str(offset))
    try:
        value = float((row or {}).get("regret3_eur_mwh"))
    except (TypeError, ValueError):
        return float("inf")
    return value if np.isfinite(value) else float("inf")


def assign_models(models: list[WeatherModel]) -> dict[int, WeatherModel]:
    """Lead day -> model. Each lead day goes to the model accepted for it with the lowest
    regret on its locked test (cheapest-period cost, the steering metric); ties and
    models without metrics keep the model_candidates order. Today (0) follows D+1."""
    chosen: dict[int, WeatherModel] = {}
    for offset in range(1, MAX_OFFSET + 1):
        eligible = [m for m in models if offset in model_offsets(m)]
        if eligible:
            chosen[offset] = min(eligible, key=lambda m: _regret(m, offset))  # min is stable
    if chosen:
        chosen[0] = chosen.get(1) or chosen[min(chosen)]
    return chosen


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


def _band(model: WeatherModel, data: FeatureData):
    """(issued, hours) -> the model's P10/P50/P90 as it would have been at `issued`."""

    def band(issued: pd.Timestamp, hours: pd.DatetimeIndex) -> pd.DataFrame:
        return model.predict(build_features(data, issued, hours))

    return band


def forecast_frame(
    data: FeatureData,
    model: WeatherModel | dict[int, WeatherModel] | None,
    now: pd.Timestamp,
    hours: pd.DatetimeIndex,
    correction_days: int = 0,
    correction_mode: str = "shift",
    anchor_tau: float = 0.0,
    continuity_tau: float = 0.0,
    confirmed_until: pd.Timestamp | None = None,
) -> tuple[pd.DataFrame, str]:
    """p10/p50/p90/status/version per hour, and the primary version (the one for D+1).

    `model` is one model or a lead day -> model mapping (see assign_models). `hours` is
    the baseline horizon (72 h); hours beyond it that a model covers (accepted lead day,
    weather available) are added. `confirmed_until` is the end of the prices actually
    received, for the continuity start only: the live forecaster has them some time before
    the conservative publication time that `known_prices` applies. Without it (hindcasts)
    that rule holds here too.
    """
    if isinstance(model, WeatherModel):
        by_offset = {o: model for o in model_offsets(model)}
    else:
        by_offset = dict(model or {})
    fi = data.prices.get("FI", pd.Series(dtype=float))
    base = median_4_weeks(fi, now, hours).fillna(same_hour_last_week(fi, now, hours))
    out = pd.DataFrame(
        {"p10": np.nan, "p50": base, "p90": np.nan, "status": "degraded", "version": BASELINE_VERSION},
        index=hours,
    )
    primary = BASELINE_VERSION
    shifts: dict[str, float | tuple[float, float]] = {}
    bands: dict[str, dict[int, tuple[float, float]]] = {}
    if by_offset:
        all_hours = extended_hours(hours, now, set(by_offset))
        feats = build_features(data, now, all_hours)
        offsets = feats["day_offset"].astype(int)
        covered = has_weather(feats)
        out = out.reindex(all_hours)
        predicted = pd.Index([])
        produced: dict[int, pd.Series] = {}
        for m in {id(m): m for m in by_offset.values()}.values():
            mine = covered & offsets.isin([o for o, x in by_offset.items() if x is m])
            if not mine.any():
                continue
            pred = m.predict(feats[mine])
            # A non-finite median is not a forecast: those hours keep the baseline.
            usable = pred.index[np.isfinite(pred["p50"].to_numpy(dtype=float))]
            if len(usable) < len(pred):
                missing = len(pred) - len(usable)
                log.warning("%s gave no usable median for %d hours", model_version(m), missing)
            if not len(usable):
                continue
            pred = pred.loc[usable]
            if correction_days:
                cal = recent_calibration(
                    _band(m, data),
                    fi,
                    now,
                    tuple(sorted(model_offsets(m) - {0})),
                    correction_days,
                    mode=correction_mode,
                    anchor_tau=anchor_tau,
                )
                pred = cal.apply(pred, offsets.loc[pred.index])
                shifts[model_version(m)] = (
                    round(cal.shift, 2) if cal.scale == 1.0 else (round(cal.scale, 3), round(cal.shift, 2))
                )
                bands[model_version(m)] = {
                    o: (round(cal.lower[o], 1), round(cal.upper[o], 1)) for o in sorted(cal.lower)
                }
            for col in ("p10", "p50", "p90"):
                out.loc[pred.index, col] = pred[col]
            out.loc[pred.index, "status"] = "ok"
            out.loc[pred.index, "version"] = model_version(m)
            predicted = predicted.union(pred.index)
            produced[id(m)] = offsets.loc[pred.index]
        if len(predicted):
            # The primary version is the model that actually produced the earliest lead day
            # (D+1 when it is there), not just the one assigned to it.
            primary = model_version(
                min(
                    (m for m in by_offset.values() if id(m) in produced),
                    key=lambda m: (int(produced[id(m)].min()), model_version(m)),
                )
            )
        else:
            log.warning("no weather run covers the horizon; using the baseline")
        # Beyond the baseline horizon only model hours are kept.
        out = out[out.index.isin(hours) | out.index.isin(predicted)]
    out.loc[out["p50"].isna(), "status"] = "unavailable"
    out.loc[out["status"] != "ok", "version"] = BASELINE_VERSION
    known = known_prices(fi, now)
    if confirmed_until is not None and not fi.empty:
        known = fi[fi.index < confirmed_until]
    out.attrs["continuity_gap"] = continuity(out, known, continuity_tau)
    out.attrs["level_shift"] = shifts
    out.attrs["band_adjust"] = bands
    return out, primary


def continuity(frame: pd.DataFrame, known: pd.Series, tau: float) -> float | None:
    """Start the forecast from the last confirmed price, in place.

    When the first forecast hour directly follows the last known price, the gap between
    the two is added to p10/p50/p90 with weight exp(-hours from the first forecast hour /
    tau), so the forecast continues from the confirmed level and returns to the model's
    own level over the next hours. Returns the gap (EUR/MWh), or None when not applied.
    """
    if tau <= 0 or known.empty:
        return None
    forecast = frame.index[frame["p50"].notna()]
    if not len(forecast):
        return None
    first = forecast.min()
    last_known = known.index.max()
    if first != last_known + pd.Timedelta(hours=1) or not np.isfinite(known.iloc[-1]):
        return None
    gap = float(known.iloc[-1]) - float(frame.at[first, "p50"])
    ahead = ((frame.index - first) / pd.Timedelta(hours=1)).to_numpy(dtype=float)
    weight = np.where(ahead >= 0, np.exp(-np.maximum(ahead, 0) / tau), 0.0)
    for col in ("p10", "p50", "p90"):
        frame[col] = frame[col] + gap * weight
    return round(gap, 2)


def _ensure_version(conn, version: str, model: WeatherModel | None, activate: bool = True) -> None:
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
    stmt = insert(ModelVersion).values(**values)
    if model is not None and version != BASELINE_VERSION:
        # Same artefact (same hash) may have moved or gained metrics, e.g. after a rename.
        stmt = stmt.on_conflict_do_update(
            index_elements=[ModelVersion.version],
            set_={"artifact_path": stmt.excluded.artifact_path, "metrics": stmt.excluded.metrics},
        )
    else:
        stmt = stmt.on_conflict_do_nothing()
    conn.execute(stmt)
    if not activate:
        return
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
        # The level correction re-forecasts the last days, so it needs their weather runs.
        weather_since=now_ts - pd.Timedelta(days=3 + settings.level_correction_days + MAX_OFFSET + 1),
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
    by_offset = assign_models(find_models(settings))
    frame, version = forecast_frame(
        data,
        by_offset,
        now_ts,
        hours,
        settings.level_correction_days,
        settings.level_correction_mode,
        settings.anchor_tau_hours,
        settings.continuity_tau_hours,
        confirmed_until=_utc(pd.Timestamp(confirmed_until)) if confirmed_until else None,
    )
    if frame.attrs.get("continuity_gap") is not None:
        log.info(
            "continuity: started from the last confirmed price (gap %s EUR/MWh)",
            frame.attrs["continuity_gap"],
        )
    if frame.attrs.get("level_shift"):
        log.info(
            "level correction (%s; shift EUR/MWh, or (scale, shift)) by model: %s",
            settings.level_correction_mode,
            frame.attrs["level_shift"],
        )
        log.info("band calibration (P10 down, P90 up per lead day) by model: %s", frame.attrs["band_adjust"])
    models = {model_version(m): m for m in by_offset.values()}
    with engine.begin() as conn:
        # Rows of other lead-day models and the baseline first; the primary model last,
        # so it ends up as the active one.
        for ver in sorted(set(frame["version"]), key=lambda v: v == version):
            if ver in models:
                _ensure_version(conn, ver, models[ver], activate=ver == version)
            elif ver == version:
                _ensure_version(conn, ver, None)
            else:
                _ensure_version_row_only(conn, ver)
        if version not in set(frame["version"]):
            _ensure_version(conn, version, models.get(version))
        for ver, part in frame.groupby("version"):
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
    if len(models) > 1:
        log.info(
            "lead days by model: %s",
            ", ".join(f"D+{o}={model_version(m)}" for o, m in sorted(by_offset.items()) if o),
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
