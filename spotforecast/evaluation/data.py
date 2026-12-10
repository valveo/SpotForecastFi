"""Load data for backtests from the database."""

from __future__ import annotations

import pandas as pd
from sqlalchemy import Engine, text


def load_prices(engine: Engine, area: str = "FI", source: str = "entsoe") -> pd.DataFrame:
    """All confirmed prices of an area at their original resolution."""
    with engine.connect() as conn:
        frame = pd.read_sql(
            text(
                "SELECT valid_from, valid_to, price_eur_mwh AS price FROM market_prices "
                "WHERE area = :area AND source = :source ORDER BY valid_from"
            ),
            conn,
            params={"area": area, "source": source},
        )
    frame["valid_from"] = pd.to_datetime(frame["valid_from"], utc=True)
    frame["valid_to"] = pd.to_datetime(frame["valid_to"], utc=True)
    return frame


def load_weather(engine: Engine, model: str = "ecmwf_ifs") -> pd.DataFrame:
    """Every stored weather run: issued_at, available_at, location, variable, valid_from, value."""
    with engine.connect() as conn:
        frame = pd.read_sql(
            text(
                "SELECT issued_at, available_at, area AS location, metric AS variable, valid_from, value "
                "FROM input_forecasts WHERE source = :source AND issued_at IS NOT NULL"
            ),
            conn,
            params={"source": f"open-meteo:{model}"},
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


def load_feature_data(engine: Engine, locations: tuple[str, ...], model: str = "ecmwf_ifs"):
    from spotforecast.features.weather_model import NEIGHBOURS, FeatureData
    from spotforecast.timeutil import to_hourly

    prices = {area: to_hourly(load_prices(engine, area)) for area in ("FI", *NEIGHBOURS)}
    return FeatureData(
        prices=prices, weather=load_weather(engine, model), locations=locations, outages=outage_lookup(engine)
    )
