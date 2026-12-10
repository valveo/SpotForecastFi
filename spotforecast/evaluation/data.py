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
