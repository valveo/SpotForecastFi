"""Store Open-Meteo model runs in input_forecasts.

One source_run per (model, run). source is "open-meteo:<model>", metric the
Open-Meteo variable name and area the location name. issued_at is the run's
initialisation time. available_at is the real fetch time for live collection,
or initialisation time + publish delay for history fetched later
(availability_basis "model_run_plus_delay"), never the import time.
"""

from __future__ import annotations

import hashlib
from datetime import datetime, timedelta

from sqlalchemy import Connection, select
from sqlalchemy.dialects.postgresql import insert

from spotforecast.collectors.openmeteo import RunResponse
from spotforecast.db.models import InputForecast, SourceRun


def source_name(model: str) -> str:
    return f"open-meteo:{model}"


def dataset_name(run: datetime) -> str:
    return run.strftime("run=%Y-%m-%dT%H:%MZ")


def has_run(conn: Connection, model: str, run: datetime) -> bool:
    return (
        conn.execute(
            select(SourceRun.id).where(
                SourceRun.source == source_name(model),
                SourceRun.dataset == dataset_name(run),
                SourceRun.status == "ok",
            )
        ).first()
        is not None
    )


def store_run(conn: Connection, response: RunResponse, live: bool, publish_delay: timedelta) -> int:
    if live:
        available_at, basis = response.retrieved_at, "retrieved"
    else:
        available_at, basis = response.run + publish_delay, "model_run_plus_delay"
    run_id = conn.execute(
        insert(SourceRun)
        .values(
            source=source_name(response.model),
            dataset=dataset_name(response.run),
            retrieved_at=response.retrieved_at,
            issued_at=response.run,
            available_at=available_at,
            availability_basis=basis,
            status="ok",
            payload_sha256=hashlib.sha256(response.body).hexdigest(),
        )
        .returning(SourceRun.id)
    ).scalar_one()
    if response.values:
        conn.execute(
            insert(InputForecast).on_conflict_do_nothing(constraint="uq_input_forecasts_key"),
            [
                {
                    "run_id": run_id,
                    "source": source_name(response.model),
                    "metric": v.variable,
                    "area": v.location,
                    "issued_at": response.run,
                    "retrieved_at": response.retrieved_at,
                    "available_at": available_at,
                    "valid_from": v.valid_from,
                    "valid_to": v.valid_to,
                    "value": v.value,
                    "unit": v.unit,
                }
                for v in response.values
            ],
        )
    return len(response.values)
