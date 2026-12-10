"""WeatherModel: LightGBM median (P50) on point-in-time weather and price features.

Saved as LightGBM's own text model file plus a JSON manifest; no pickle.
The manifest pins the feature schema and column order, and loading checks
the model file's SHA-256 before use.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from pathlib import Path

import lightgbm as lgb
import numpy as np
import pandas as pd

from spotforecast.evaluation.backtest import decision_times
from spotforecast.features.weather_model import FEATURE_SCHEMA, FeatureData, build_features, feature_names
from spotforecast.timeutil import HELSINKI, day_hours, last_known_day

MANIFEST_SCHEMA = "spotforecast.model/1"
MODEL_FILE = "model.txt"
MANIFEST_FILE = "manifest.json"
OFFSETS = (1, 2, 3)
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
            feats["target"] = target.to_numpy()
            feats["decision_time"] = decision
            feats["offset"] = offset
            frames.append(feats)
    if not frames:
        return pd.DataFrame()
    rows = pd.concat(frames)
    return rows[rows["target"].notna()]


@dataclass
class WeatherModel:
    booster: lgb.Booster
    manifest: dict

    @property
    def features(self) -> list[str]:
        return self.manifest["features"]

    def predict(self, feats: pd.DataFrame) -> pd.DataFrame:
        if list(feats.columns) != self.features:
            raise ModelError("feature columns do not match the model's schema")
        p50 = self.booster.predict(feats.to_numpy(dtype=float))
        band = self.manifest.get("band", {})
        offsets = feats["day_offset"].astype(int).astype(str)
        lo = offsets.map(lambda o: band.get(o, {}).get("p10", np.nan)).to_numpy(dtype=float)
        hi = offsets.map(lambda o: band.get(o, {}).get("p90", np.nan)).to_numpy(dtype=float)
        return pd.DataFrame({"p10": p50 + lo, "p50": p50, "p90": p50 + hi}, index=feats.index)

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
        return cls(booster, manifest)


def train(
    rows: pd.DataFrame,
    locations: tuple[str, ...],
    valid_from: pd.Timestamp,
    weather_meta: dict,
    half_life_days: float = 365.0,
    max_rounds: int = 2000,
) -> WeatherModel:
    """Train on rows with decision_time < valid_from; early stopping and the band on the rest.

    Give only training + validation rows here; keep the locked test period out.
    """
    names = feature_names(locations)
    train_rows = rows[rows["decision_time"] < valid_from]
    val_rows = rows[rows["decision_time"] >= valid_from]
    if len(train_rows) < 500 or len(val_rows) < 100:
        raise ModelError(f"not enough rows: {len(train_rows)} train, {len(val_rows)} validation")
    age = (valid_from - train_rows["decision_time"]).dt.total_seconds() / 86400
    weight = np.power(0.5, age / half_life_days)
    dtrain = lgb.Dataset(train_rows[names], train_rows["target"], weight=weight, feature_name=names)
    dval = lgb.Dataset(val_rows[names], val_rows["target"], reference=dtrain)
    booster = lgb.train(
        PARAMS,
        dtrain,
        num_boost_round=max_rounds,
        valid_sets=[dval],
        callbacks=[lgb.early_stopping(100, verbose=False)],
    )
    residual = val_rows["target"].to_numpy() - booster.predict(val_rows[names].to_numpy(dtype=float))
    band = {}
    for offset in OFFSETS:
        r = residual[val_rows["offset"].to_numpy() == offset]
        if len(r) >= 24:
            band[str(offset)] = {"p10": float(np.quantile(r, 0.1)), "p90": float(np.quantile(r, 0.9))}
    manifest = {
        "schema": MANIFEST_SCHEMA,
        "model_type": "lightgbm-p50",
        "feature_schema": FEATURE_SCHEMA,
        "features": names,
        "weather": weather_meta,
        "training_cutoff": val_rows["decision_time"].max().isoformat(),
        "validation_from": valid_from.isoformat(),
        "trained_at": datetime.now(UTC).isoformat(),
        "best_iteration": booster.best_iteration,
        "band": band,
        "params": PARAMS,
        "metrics": {},
    }
    return WeatherModel(booster, manifest)
