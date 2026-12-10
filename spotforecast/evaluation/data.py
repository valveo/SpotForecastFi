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


def load_weather(engine: Engine, model: str = "ecmwf_ifs", since: pd.Timestamp | None = None) -> pd.DataFrame:
    """Stored weather runs: issued_at, available_at, location, variable, valid_from, value."""
    with engine.connect() as conn:
        frame = pd.read_sql(
            text(
                "SELECT issued_at, available_at, area AS location, metric AS variable, valid_from, value "
                "FROM input_forecasts WHERE source = :source AND issued_at IS NOT NULL "
                "AND (CAST(:since AS timestamptz) IS NULL OR issued_at >= :since)"
            ),
            conn,
            params={
                "source": f"open-meteo:{model}",
                "since": None if since is None else since.to_pydatetime(),
            },
        )
    for col in ("issued_at", "available_at", "valid_from"):
        frame[col] = pd.to_datetime(frame[col], utc=True)
    return frame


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
