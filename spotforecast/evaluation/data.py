"""Load data for backtests from the database."""

from __future__ import annotations

import pandas as pd
from sqlalchemy import Engine, text


def load_prices(
    engine: Engine, area: str = "FI", source: str | None = None, since: pd.Timestamp | None = None
) -> pd.DataFrame:
    """Confirmed prices of an area at their original resolution (all, or from `since`).

    Without `source`, each day comes from the best source that has it (ENTSO-E, then Elering).
    """
    table = "best_market_prices" if source is None else "market_prices"
    with engine.connect() as conn:
        frame = pd.read_sql(
            text(
                f"SELECT valid_from, valid_to, price_eur_mwh AS price FROM {table} "  # noqa: S608
                "WHERE area = :area AND (CAST(:source AS text) IS NULL OR source = :source) "
                "AND (CAST(:since AS timestamptz) IS NULL OR valid_from >= :since) ORDER BY valid_from"
            ),
            conn,
            params={
                "area": area,
                "source": source,
                "since": None if since is None else since.to_pydatetime(),
            },
        )
    frame["valid_from"] = pd.to_datetime(frame["valid_from"], utc=True)
    frame["valid_to"] = pd.to_datetime(frame["valid_to"], utc=True)
    return frame


WEATHER_CHUNK_ROWS = 250_000


def load_weather(engine: Engine, model: str = "ecmwf_ifs", since: pd.Timestamp | None = None) -> pd.DataFrame:
    """Stored weather runs: issued_at, available_at, location, variable, valid_from, value.

    Read in chunks with location and variable as categoricals: a full history is tens of
    millions of rows, and plain Python strings and datetimes per row took over 10 GB.
    """
    params = {"source": f"open-meteo:{model}", "since": None if since is None else since.to_pydatetime()}
    where = (
        "FROM input_forecasts WHERE source = :source AND issued_at IS NOT NULL "
        "AND (CAST(:since AS timestamptz) IS NULL OR issued_at >= :since)"
    )
    with engine.connect() as conn:
        names = conn.execute(text(f"SELECT DISTINCT area, metric {where}"), params).all()
        locations = pd.CategoricalDtype(sorted({a for a, _ in names}))
        variables = pd.CategoricalDtype(sorted({m for _, m in names}))
        chunks = []
        # Server-side cursor: without it the driver fetches every row up front anyway.
        stream = conn.execution_options(stream_results=True, max_row_buffer=WEATHER_CHUNK_ROWS)
        select = "SELECT issued_at, available_at, area AS location, metric AS variable, valid_from, value"
        for chunk in pd.read_sql(
            text(f"{select} {where}"),
            stream,
            params=params,
            chunksize=WEATHER_CHUNK_ROWS,
        ):
            for col in ("issued_at", "available_at", "valid_from"):
                chunk[col] = pd.to_datetime(chunk[col], utc=True)
            chunk["location"] = chunk["location"].astype(locations)
            chunk["variable"] = chunk["variable"].astype(variables)
            chunk["value"] = chunk["value"].astype(float)
            chunks.append(chunk)
    columns = ["issued_at", "available_at", "location", "variable", "valid_from", "value"]
    if not chunks:
        return pd.DataFrame(columns=columns)
    return pd.concat(chunks, ignore_index=True)[columns]


def outage_lookup(engine: Engine, area: str = "FI"):
    """(decision, hours) -> hourly unavailable nuclear MW known at the decision time."""
    from spotforecast.features.outages import unavailable_capacity

    def lookup(decision: pd.Timestamp, hours: pd.DatetimeIndex) -> pd.Series:
        with engine.connect() as conn:
            rows = unavailable_capacity(
                conn,
                decision.to_pydatetime(),
                hours[0].to_pydatetime(),
                (hours[-1] + pd.Timedelta(hours=1)).to_pydatetime(),
                area=area,
            )
        s = pd.Series({pd.Timestamp(t): v for t, v in rows}, dtype=float)
        s.index = pd.DatetimeIndex(s.index).tz_convert("UTC")
        return s

    return lookup


def load_feature_data(
    engine: Engine,
    locations: tuple[str, ...],
    model: str = "ecmwf_ifs",
    prices_since: pd.Timestamp | None = None,
    weather_since: pd.Timestamp | None = None,
):
    """Inputs for the WeatherModel. Give the since limits for live forecasting; None loads all."""
    from spotforecast.features.weather_model import NEIGHBOURS, FeatureData
    from spotforecast.timeutil import to_hourly

    prices = {area: to_hourly(load_prices(engine, area, since=prices_since)) for area in ("FI", *NEIGHBOURS)}
    return FeatureData(
        prices=prices,
        weather=load_weather(engine, model, since=weather_since),
        locations=locations,
        outages=outage_lookup(engine),
    )
