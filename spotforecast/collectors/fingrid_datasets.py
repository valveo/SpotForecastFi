"""What each Fingrid dataset means once it is in the database."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import timedelta
from typing import Literal


@dataclass(frozen=True)
class FingridDataset:
    id: int
    metric: str
    kind: Literal["forecast", "observation"]
    unit: str = "MW"
    # Real-time datasets have startTime == endTime; give them this length.
    instant_length: timedelta | None = None


DATASETS: dict[int, FingridDataset] = {
    d.id: d
    for d in (
        FingridDataset(245, "wind_power_forecast", "forecast"),
        FingridDataset(246, "wind_power_forecast_day_ahead", "forecast"),
        FingridDataset(247, "solar_power_forecast_daily", "forecast"),
        FingridDataset(248, "solar_power_forecast", "forecast"),
        FingridDataset(165, "consumption_forecast_day_ahead", "forecast"),
        FingridDataset(166, "consumption_forecast", "forecast"),
        FingridDataset(75, "wind_power", "observation"),
        FingridDataset(124, "consumption", "observation"),
        FingridDataset(74, "production", "observation"),
    )
}

OBSERVATION_DATASETS = tuple(d.id for d in DATASETS.values() if d.kind == "observation")
