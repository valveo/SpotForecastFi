"""WeatherModel: LightGBM quantile models (P10, P50, P90) on point-in-time weather and price features.

Up to D+5, as far as the weather runs reach: rows without weather are neither
trained on nor forecast. P10 and P90 come from their own quantile models, widened
or narrowed per lead day on the validation period so that about 80 % of actual
prices fall inside (split-conformal calibration). Models saved before the quantile
models existed use an empirical residual band instead.

Saved as LightGBM's own text model files plus a JSON manifest; no pickle. The
manifest pins the feature schema and column order, and loading checks every model
file's SHA-256 before use.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, time, timedelta
from pathlib import Path

import lightgbm as lgb
import numpy as np
import pandas as pd

from spotforecast.evaluation.backtest import decision_times
from spotforecast.features.weather_model import (
    FEATURE_SCHEMA,
    HOLIDAY_CALENDAR,
    FeatureData,
    build_features,
    feature_names,
    official_holidays,
)
from spotforecast.timeutil import HELSINKI, day_hours, last_known_day

MANIFEST_SCHEMA = "spotforecast.model/1"
MODEL_FILE = "model.txt"
QUANTILE_FILES = {"p10": "model_p10.txt", "p90": "model_p90.txt"}
MANIFEST_FILE = "manifest.json"
OFFSETS = (1, 2, 3, 4, 5)
TARGET_COVERAGE = 0.8  # P10..P90
PARAMS = {
    "objective": "quantile",
    "alpha": 0.5,
    "learning_rate": 0.03,
    "num_leaves": 31,
    "min_data_in_leaf": 50,
    "feature_fraction": 0.8,
    "bagging_fraction": 0.8,
    "bagging_freq": 1,
    "lambda_l2": 1.0,
    "verbose": -1,
    "seed": 42,
    "num_threads": 0,
}


class ModelError(RuntimeError):
    pass


def training_rows(
    data: FeatureData, first: date, last: date, decision_at: time = time(10, 0)
) -> pd.DataFrame:
    """Feature rows with target and decision metadata for every forecasting task in the range."""
    fi = data.prices["FI"]
    frames = []
    for decision in decision_times(first, last, decision_at):
        known = last_known_day(decision)
        decision_day = decision.tz_convert(HELSINKI).date()
        for offset in OFFSETS:
            day = decision_day + timedelta(days=offset)
            if day <= known:
                continue
            hours = day_hours(day)
            target = fi.reindex(hours)
            if target.isna().all():
                continue
            feats = build_features(data, decision, hours)
            # No weather run reaches these hours: nothing to learn from (and nothing
            # will be forecast for them either).
            covered = has_weather(feats)
            if not covered.any():
                continue
            feats = feats[covered]
            target = target[covered.to_numpy()]
            feats["target"] = target.to_numpy()
            feats["decision_time"] = decision
            feats["offset"] = offset
            frames.append(feats)
    if not frames:
        return pd.DataFrame()
    rows = pd.concat(frames)
    return rows[rows["target"].notna()]


TARGETS = ("level", "residual", "scaled")
SPREAD_FLOOR = 20.0  # EUR/MWh: smallest daily range a scaled model divides by


def level_base(feats: pd.DataFrame) -> pd.Series:
    """Recent price level a residual model predicts the deviation from (all known at decision time):
    the 4-week median of the same hour, else the same hour last week, else yesterday's mean."""
    return feats["fi_median_4w"].fillna(feats["fi_same_hour_last_week"]).fillna(feats["fi_last_day_mean"])


def level_spread(feats: pd.DataFrame) -> pd.Series:
    """Recent price swing a scaled model measures in: yesterday's max - min (known at
    decision time), at least SPREAD_FLOOR so quiet days do not blow the target up."""
    spread = feats["fi_last_day_max"] - feats["fi_last_day_min"]
    return spread.fillna(SPREAD_FLOOR).clip(lower=SPREAD_FLOOR)


def relative_prices(feats: pd.DataFrame, base: np.ndarray, scale: np.ndarray | float = 1.0) -> pd.DataFrame:
    """Price features minus the level base (and divided by the spread for a scaled
    model), so the model is level-invariant too: otherwise a price level outside the
    training range still pulls the residual."""
    out = feats.copy()
    for col in out.columns:
        if col.startswith("fi_") or col.endswith("_last_day_mean"):
            out[col] = (out[col].to_numpy(dtype=float) - base) / scale
    return out


def target_frame(feats: pd.DataFrame, target: str) -> tuple[np.ndarray, np.ndarray]:
    """(base, scale) per row: price = base + scale * model output."""
    if target == "level":
        return np.zeros(len(feats)), np.ones(len(feats))
    base = level_base(feats).to_numpy(dtype=float)
    scale = level_spread(feats).to_numpy(dtype=float) if target == "scaled" else np.ones(len(feats))
    return base, scale


def has_weather(feats: pd.DataFrame) -> pd.Series:
    """Rows whose weather features are present (a run covers the hour)."""
    return feats["temp_mean"].notna() & feats["wind100_mean"].notna()


@dataclass
class WeatherModel:
    booster: lgb.Booster
    manifest: dict
    quantiles: dict[str, lgb.Booster] = field(default_factory=dict)

    @property
    def features(self) -> list[str]:
        return self.manifest["features"]

    def predict(self, feats: pd.DataFrame) -> pd.DataFrame:
        """P10/P50/P90 per row; rows without weather are NaN (never guessed)."""
        if list(feats.columns) != self.features:
            raise ModelError("feature columns do not match the model's schema")
        if self.manifest.get("holiday_calendar") != HOLIDAY_CALENDAR:
            # Trained before the Christmas season counted as a holiday: keep its input.
            feats = feats.assign(is_holiday=official_holidays(pd.DatetimeIndex(feats.index)))
        target = self.manifest.get("target", "level")
        base, scale = target_frame(feats, target)
        x = (feats if target == "level" else relative_prices(feats, base, scale)).to_numpy(dtype=float)
        p50 = self.booster.predict(x) * scale + base
        offsets = feats["day_offset"].astype(int).astype(str)
        if self.quantiles:
            shift = self.manifest.get("conformal", {})
            q = offsets.map(lambda o: shift.get(o, 0.0)).to_numpy(dtype=float)
            lo = (self.quantiles["p10"].predict(x) - q) * scale + base
            hi = (self.quantiles["p90"].predict(x) + q) * scale + base
        else:
            band = self.manifest.get("band", {})
            lo = p50 + offsets.map(lambda o: band.get(o, {}).get("p10", np.nan)).to_numpy(dtype=float)
            hi = p50 + offsets.map(lambda o: band.get(o, {}).get("p90", np.nan)).to_numpy(dtype=float)
        # Separate quantile models can cross; keep the order.
        stacked = np.sort(np.vstack([lo, p50, hi]), axis=0)
        lo, hi = stacked[0], stacked[2]
        out = pd.DataFrame({"p10": lo, "p50": p50, "p90": hi}, index=feats.index)
        out[~has_weather(feats).to_numpy()] = np.nan
        return out

    def forecaster(self, data: FeatureData):
        """A callable for run_backtest: (decision, hours) -> P50 series."""

        def forecast(decision: pd.Timestamp, hours: pd.DatetimeIndex) -> pd.Series:
            return self.predict(build_features(data, decision, hours))["p50"]

        return forecast

    def save(self, directory: Path) -> Path:
        directory.mkdir(parents=True, exist_ok=True)
        model_path = directory / MODEL_FILE
        self.booster.save_model(str(model_path))
        manifest = dict(self.manifest)
        manifest["sha256"] = hashlib.sha256(model_path.read_bytes()).hexdigest()
        files = {}
        for name, booster in self.quantiles.items():
            path = directory / QUANTILE_FILES[name]
            booster.save_model(str(path))
            files[name] = {"file": path.name, "sha256": hashlib.sha256(path.read_bytes()).hexdigest()}
        if files:
            manifest["quantile_models"] = files
        (directory / MANIFEST_FILE).write_text(
            json.dumps(manifest, indent=2, sort_keys=True), encoding="utf-8"
        )
        self.manifest = manifest
        return directory

    @classmethod
    def load(cls, directory: Path, locations: tuple[str, ...] | None = None) -> WeatherModel:
        manifest = json.loads((directory / MANIFEST_FILE).read_text(encoding="utf-8"))
        if manifest.get("schema") != MANIFEST_SCHEMA:
            raise ModelError(f"unknown manifest schema {manifest.get('schema')!r}")
        if manifest.get("feature_schema") != FEATURE_SCHEMA:
            raise ModelError(
                f"model uses feature schema {manifest.get('feature_schema')!r}, "
                f"this code builds {FEATURE_SCHEMA!r}"
            )
        if locations is not None and manifest["features"] != feature_names(locations):
            raise ModelError("model was trained with different weather locations")
        model_bytes = (directory / MODEL_FILE).read_bytes()
        if hashlib.sha256(model_bytes).hexdigest() != manifest.get("sha256"):
            raise ModelError("model file checksum does not match the manifest")
        booster = lgb.Booster(model_str=model_bytes.decode("utf-8"))
        if booster.feature_name() != manifest["features"]:
            raise ModelError("model file features do not match the manifest")
        quantiles = {}
        for name, entry in (manifest.get("quantile_models") or {}).items():
            if name not in QUANTILE_FILES or entry.get("file") != QUANTILE_FILES[name]:
                raise ModelError(f"unexpected quantile model {name!r}")
            if not (directory / entry["file"]).is_file():
                raise ModelError(f"{entry['file']} is missing")
            data = (directory / entry["file"]).read_bytes()
            if hashlib.sha256(data).hexdigest() != entry.get("sha256"):
                raise ModelError(f"{entry['file']} checksum does not match the manifest")
            quantiles[name] = lgb.Booster(model_str=data.decode("utf-8"))
            if quantiles[name].feature_name() != manifest["features"]:
                raise ModelError(f"{entry['file']} features do not match the manifest")
        if quantiles and set(quantiles) != set(QUANTILE_FILES):
            raise ModelError("quantile models incomplete")
        return cls(booster, manifest, quantiles)


def conformal_shift(scores: np.ndarray, coverage: float) -> float:
    """The split-conformal quantile: the ceil((n+1)*coverage)-th smallest score.

    An actual order statistic, not an interpolated quantile: the finite-sample
    correction under exchangeability. Hourly prices are dependent and the same
    validation rows also drive early stopping, so the coverage is a target, not a
    guarantee. When n is too small for that rank the largest score is used.
    """
    ordered = np.sort(np.asarray(scores, dtype=float))
    rank = min(len(ordered), int(np.ceil((len(ordered) + 1) * coverage)))
    return float(ordered[rank - 1])


def train(
    rows: pd.DataFrame,
    locations: tuple[str, ...],
    valid_from: pd.Timestamp,
    weather_meta: dict,
    half_life_days: float = 365.0,
    max_rounds: int = 2000,
    target: str = "level",
) -> WeatherModel:
    """Train on rows with decision_time < valid_from; early stopping and the band on the rest.

    Give only training + validation rows here; keep the locked test period out.
    """
    names = feature_names(locations)
    if target not in TARGETS:
        raise ModelError(f"unknown target {target!r}, use one of {TARGETS}")
    if target != "level":
        # residual: learn the deviation from the recent price level, so a level shift
        # between training and use (season, fuel prices) does not become a forecast bias.
        # scaled: also measure it in yesterday's price range, so the forecast's swing
        # follows how volatile prices are now (a flat model under-draws peaks otherwise).
        base, scale = target_frame(rows, target)
        keep = ~np.isnan(base)
        rows = rows[keep].copy()
        base, scale = base[keep], scale[keep]
        rows["target"] = (rows["target"].to_numpy(dtype=float) - base) / scale
        rows[names] = relative_prices(rows[names], base, scale)
    train_rows = rows[rows["decision_time"] < valid_from]
    val_rows = rows[rows["decision_time"] >= valid_from]
    if len(train_rows) < 500 or len(val_rows) < 100:
        raise ModelError(f"not enough rows: {len(train_rows)} train, {len(val_rows)} validation")
    age = (valid_from - train_rows["decision_time"]).dt.total_seconds() / 86400
    weight = np.power(0.5, age / half_life_days)
    dtrain = lgb.Dataset(train_rows[names], train_rows["target"], weight=weight, feature_name=names)
    dval = lgb.Dataset(val_rows[names], val_rows["target"], reference=dtrain)

    def fit(alpha: float) -> lgb.Booster:
        return lgb.train(
            PARAMS | {"alpha": alpha},
            dtrain,
            num_boost_round=max_rounds,
            valid_sets=[dval],
            callbacks=[lgb.early_stopping(100, verbose=False)],
        )

    booster = fit(0.5)
    quantiles = {"p10": fit(0.1), "p90": fit(0.9)}
    x_val = val_rows[names].to_numpy(dtype=float)
    y_val = val_rows["target"].to_numpy()
    val_offsets = val_rows["offset"].to_numpy()
    lo, hi = quantiles["p10"].predict(x_val), quantiles["p90"].predict(x_val)
    # Split-conformal (CQR): per lead day, the shift that puts TARGET_COVERAGE of the
    # validation prices inside [P10 - q, P90 + q]; negative q narrows a too-wide band.
    conformal, coverage = {}, {}
    score = np.maximum(lo - y_val, y_val - hi)
    for offset in OFFSETS:
        sel = val_offsets == offset
        n = int(sel.sum())
        if n < 24:
            continue
        q = conformal_shift(score[sel], TARGET_COVERAGE)
        conformal[str(offset)] = q
        inside = (y_val[sel] >= lo[sel] - q) & (y_val[sel] <= hi[sel] + q)
        coverage[str(offset)] = round(float(inside.mean()), 4)
    manifest = {
        "schema": MANIFEST_SCHEMA,
        "model_type": "lightgbm-quantile",
        "target": target,
        "feature_schema": FEATURE_SCHEMA,
        "holiday_calendar": HOLIDAY_CALENDAR,
        "features": names,
        "weather": weather_meta,
        "training_cutoff": val_rows["decision_time"].max().isoformat(),
        "validation_from": valid_from.isoformat(),
        "trained_at": datetime.now(UTC).isoformat(),
        "best_iteration": booster.best_iteration,
        "offsets": sorted({int(o) for o in val_rows["offset"]}),
        "conformal": conformal,
        "validation_coverage": coverage,
        "target_coverage": TARGET_COVERAGE,
        "params": PARAMS,
        "metrics": {},
    }
    return WeatherModel(booster, manifest, quantiles)
