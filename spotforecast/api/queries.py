"""Read-only queries behind the API. Prices are EUR/MWh without tax."""

from __future__ import annotations

from datetime import datetime

from sqlalchemy import Connection, text


def confirmed_prices(conn: Connection, area: str, start: datetime, end: datetime) -> list[dict]:
    rows = conn.execute(
        text(
            "SELECT valid_from, valid_to, price_eur_mwh, source FROM best_market_prices "
            "WHERE area = :area AND valid_from >= :start AND valid_from < :end ORDER BY valid_from"
        ),
        {"area": area, "start": start, "end": end},
    )
    return [dict(r._mapping) for r in rows]


def latest_forecast(conn: Connection, start: datetime, end: datetime) -> list[dict]:
    """Newest issued forecast per hour, preferring the active model over the baseline."""
    rows = conn.execute(
        text(
            """
            SELECT DISTINCT ON (f.valid_from)
                   f.valid_from, f.valid_to, f.p10, f.p50, f.p90, f.p_negative, f.p_high,
                   f.status, f.issued_at, f.model_version
            FROM price_forecasts f
            JOIN model_versions m ON m.version = f.model_version
            WHERE f.valid_from >= :start AND f.valid_from < :end
            ORDER BY f.valid_from, f.issued_at DESC, m.active DESC
            """
        ),
        {"start": start, "end": end},
    )
    return [dict(r._mapping) for r in rows]


def health(conn: Connection) -> dict:
    row = conn.execute(
        text(
            """
            SELECT (SELECT max(valid_to) FROM market_prices WHERE area = 'FI') AS prices_until,
                   (SELECT max(received_at) FROM market_prices WHERE area = 'FI') AS prices_received_at,
                   (SELECT max(issued_at) FROM price_forecasts) AS forecast_issued_at,
                   (SELECT max(available_at) FROM source_runs
                     WHERE left(source, 11) = 'open-meteo:') AS weather_at,
                   (SELECT max(retrieved_at) FROM source_runs WHERE source = 'fingrid') AS fingrid_at,
                   (SELECT version FROM model_versions WHERE active) AS active_model
            """
        )
    ).one()
    return dict(row._mapping)
