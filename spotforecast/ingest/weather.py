"""Store Open-Meteo model runs in input_forecasts.

One source_run per fetch of a (model, run); a run fetched again, for added
locations or variables or because it was still being published, gets another
source_run with only the new values, which keep their own available_at.
source is "open-meteo:<model>", metric the Open-Meteo variable name and area
the location name. issued_at is the run's initialisation time. available_at
is the real fetch time for live collection,
or initialisation time + publish delay for history fetched later
(availability_basis "model_run_plus_delay"), never the import time.
"""

from __future__ import annotations

import hashlib
from collections.abc import Iterable, Mapping
from datetime import datetime, timedelta

from sqlalchemy import Connection, func, select
from sqlalchemy.dialects.postgresql import insert

from spotforecast.collectors.openmeteo import FORECAST_HOURS, RunResponse, WeatherValue, last_valid_from
from spotforecast.db.models import InputForecast, SourceRun

# Open-Meteo serves a run while it is still arriving: about 6 h after initialisation the
# far hours can still be null. A run last fetched before this age and lacking hours is
# therefore fetched again; one fetched later than this is final, however short it is
# (e.g. history stored with a shorter forecast length).
SETTLED_AGE = timedelta(hours=24)


def source_name(model: str) -> str:
    return f"open-meteo:{model}"


def dataset_name(run: datetime) -> str:
    return run.strftime("run=%Y-%m-%dT%H:%MZ")


def stored_until(conn: Connection, model: str, run: datetime) -> dict[tuple[str, str], datetime | None]:
    """Last hour with a value per stored (location, variable) of a run, over all its fetches.

    None: the pair was fetched but had no values at all.
    """
    rows = conn.execute(
        select(
            InputForecast.area,
            InputForecast.metric,
            func.max(InputForecast.valid_from).filter(InputForecast.value.is_not(None)),
        )
        .join(SourceRun, SourceRun.id == InputForecast.run_id)
        .where(
            SourceRun.source == source_name(model),
            SourceRun.dataset == dataset_name(run),
            SourceRun.status == "ok",
        )
        .group_by(InputForecast.area, InputForecast.metric)
    )
    return {(area, metric): until for area, metric, until in rows}


def last_fetched(conn: Connection, model: str, run: datetime) -> datetime | None:
    """When the run was last fetched successfully (whether or not that added values)."""
    return conn.execute(
        select(func.max(SourceRun.retrieved_at)).where(
            SourceRun.source == source_name(model),
            SourceRun.dataset == dataset_name(run),
            SourceRun.status == "ok",
        )
    ).scalar_one()


def missing_pairs(
    conn: Connection, model: str, run: datetime, locations: Iterable[str], variables: Iterable[str]
) -> set[tuple[str, str]]:
    """Requested (location, variable) pairs of a run that are not stored completely yet.

    A run counts as fetched only for the configuration it was fetched with:
    adding a location or a variable later makes just those pairs missing.
    Locations are identified by name, so give a moved location a new name.
    A stored pair that ends before the requested forecast length is missing too,
    unless the run was last fetched after SETTLED_AGE.
    """
    wanted = {(loc, var) for loc in locations for var in variables}
    until = stored_until(conn, model, run)
    missing = wanted - until.keys()
    fetched_at = last_fetched(conn, model, run)
    if fetched_at is not None and fetched_at - run < SETTLED_AGE:
        for pair in wanted & until.keys():
            end = until[pair]
            if end is None or end < last_valid_from(run, pair[1], FORECAST_HOURS):
                missing.add(pair)
    return missing


def new_values(
    values: Iterable[WeatherValue],
    missing: set[tuple[str, str]],
    until: Mapping[tuple[str, str], datetime | None],
) -> list[WeatherValue]:
    """The values of a fetch that the run's earlier fetches (stored_until) do not have.

    A pair not stored before is kept whole; for a stored one only the hours that have
    been published since, so no hour of a run is stored twice with a value.
    """
    out = []
    for v in values:
        pair = (v.location, v.variable)
        if pair not in missing:
            continue
        if pair in until:
            end = until[pair]
            if v.value is None or (end is not None and v.valid_from <= end):
                continue
        out.append(v)
    return out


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
