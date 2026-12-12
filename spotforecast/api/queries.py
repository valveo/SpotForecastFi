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
            ORDER BY f.valid_from, f.issued_at DESC, (f.status = 'ok') DESC, m.active DESC,
                     f.model_version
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


def hourly_actuals(conn: Connection, area: str, start: datetime, end: datetime) -> list[dict]:
    """Confirmed prices as hourly time-weighted means (15-minute prices are not four observations)."""
    rows = conn.execute(
        text(
            """
            SELECT date_trunc('hour', valid_from) AS valid_from,
                   SUM(price_eur_mwh * EXTRACT(EPOCH FROM valid_to - valid_from))
                     / SUM(EXTRACT(EPOCH FROM valid_to - valid_from)) AS price_eur_mwh,
                   SUM(EXTRACT(EPOCH FROM valid_to - valid_from)) AS seconds
            FROM best_market_prices
            WHERE area = :area AND valid_from >= :start AND valid_from < :end
            GROUP BY 1
            ORDER BY 1
            """
        ),
        {"area": area, "start": start, "end": end},
    )
    return [dict(r._mapping) for r in rows if r.seconds >= 3599]


# The day-ahead auction closes at 13:00 Finnish time. A forecast counts for lead
# N if it was issued before 12:00 Finnish time N days before delivery, and at
# most a day before that, so lead 1 is the forecast one could act on before
# the auction and nothing published later leaks into it.
_LEAD_FORECASTS = text(
    """
    WITH f AS (
        SELECT f.valid_from, f.p10, f.p50, f.p90, f.issued_at, f.model_version, f.status, m.active,
               CAST(f.valid_from AT TIME ZONE 'Europe/Helsinki' AS date) AS day
        FROM price_forecasts f
        JOIN model_versions m ON m.version = f.model_version
        WHERE f.valid_from >= :start AND f.valid_from < :end AND f.p50 IS NOT NULL
    ),
    leads AS (SELECT generate_series(1, 3) AS lead_days),
    cut AS (
        SELECT f.*, leads.lead_days,
               ((f.day - leads.lead_days)::timestamp + interval '12 hours') AT TIME ZONE 'Europe/Helsinki'
                 AS decision_time
        FROM f CROSS JOIN leads
    )
    SELECT DISTINCT ON (lead_days, valid_from)
           lead_days, valid_from, p10, p50, p90, issued_at, model_version
    FROM cut
    WHERE issued_at < decision_time AND issued_at >= decision_time - interval '1 day'
    ORDER BY lead_days, valid_from, issued_at DESC, (status = 'ok') DESC, active DESC, model_version
    """
)


def lead_forecasts(conn: Connection, start: datetime, end: datetime) -> list[dict]:
    """Per lead day (1-3) and hour: the newest forecast available at that lead's decision time."""
    rows = conn.execute(_LEAD_FORECASTS, {"start": start, "end": end})
    return [dict(r._mapping) for r in rows]


def latest_inputs(
    conn: Connection, source: str, metrics: list[str], area: str, start: datetime, end: datetime
) -> list[dict]:
    """Newest version of each input forecast value."""
    rows = conn.execute(
        text(
            """
            SELECT DISTINCT ON (metric, valid_from) metric, valid_from, valid_to, value
            FROM input_forecasts
            WHERE source = :source AND area = :area AND metric = ANY(:metrics)
              AND valid_from >= :start AND valid_from < :end
            ORDER BY metric, valid_from, available_at DESC, id DESC
            """
        ),
        {"source": source, "metrics": metrics, "area": area, "start": start, "end": end},
    )
    return [dict(r._mapping) for r in rows]


def observations(
    conn: Connection, source: str, metrics: list[str], area: str, start: datetime, end: datetime
) -> list[dict]:
    rows = conn.execute(
        text(
            """
            SELECT metric, valid_from, valid_to, value FROM observations
            WHERE source = :source AND area = :area AND metric = ANY(:metrics)
              AND valid_from >= :start AND valid_from < :end
            ORDER BY metric, valid_from
            """
        ),
        {"source": source, "metrics": metrics, "area": area, "start": start, "end": end},
    )
    return [dict(r._mapping) for r in rows]


def outages(conn: Connection, area: str, now: datetime, start: datetime, end: datetime) -> list[dict]:
    """Latest revision of each outage message that is active and overlaps [start, end)."""
    rows = conn.execute(
        text(
            """
            WITH latest AS (
                SELECT DISTINCT ON (mrid) *
                FROM generation_outages
                WHERE area = :area AND created_at <= :now
                ORDER BY mrid, revision DESC, created_at DESC
            )
            SELECT l.mrid, l.revision, l.created_at, l.business_type, l.psr_type, l.unit_name,
                   l.nominal_mw, l.outage_start, l.outage_end, l.reason,
                   (SELECT min(p.available_mw) FROM generation_outage_periods p
                     WHERE p.outage_id = l.id AND p.valid_to > :start AND p.valid_from < :end)
                     AS min_available_mw
            FROM latest l
            WHERE l.status = 'active' AND l.outage_end > :start AND l.outage_start < :end
            ORDER BY l.outage_start, l.unit_name
            """
        ),
        {"area": area, "now": now, "start": start, "end": end},
    )
    return [dict(r._mapping) for r in rows]


def source_status(conn: Connection, since: datetime) -> list[dict]:
    """Per source: the newest fetch, the newest successful fetch and failures since `since`.

    ENTSO-E is split by document type: entsoe:A44 (prices) and entsoe:A80 (outages).

    Error texts are left out on purpose: they can contain request URLs.
    """
    rows = conn.execute(
        text(
            """
            SELECT CASE WHEN source = 'entsoe' THEN 'entsoe:' || left(dataset, 3) ELSE source END
                     AS source,
                   max(retrieved_at) AS last_attempt,
                   max(retrieved_at) FILTER (WHERE status = 'ok') AS last_ok,
                   max(available_at) FILTER (WHERE status = 'ok') AS last_available,
                   count(*) FILTER (WHERE status = 'failed' AND retrieved_at >= :since) AS failed_recent,
                   count(*) FILTER (WHERE retrieved_at >= :since) AS runs_recent,
                   (array_agg(status ORDER BY retrieved_at DESC))[1] AS last_status
            FROM source_runs
            GROUP BY 1
            ORDER BY 1
            """
        ),
        {"since": since},
    )
    return [dict(r._mapping) for r in rows]


def price_coverage(conn: Connection) -> list[dict]:
    rows = conn.execute(
        text(
            """
            SELECT area, source, min(valid_from) AS since, max(valid_to) AS until,
                   max(received_at) AS received_at
            FROM market_prices GROUP BY area, source ORDER BY area, source
            """
        )
    )
    return [dict(r._mapping) for r in rows]


def models(conn: Connection, tz: str = "Europe/Helsinki") -> list[dict]:
    """Installed models, each with the lead days it served in the latest forecast run."""
    rows = conn.execute(
        text(
            """
            WITH latest AS (SELECT max(issued_at) AS issued_at FROM price_forecasts)
            SELECT m.version, m.origin, m.model_type, m.training_cutoff, m.feature_schema, m.metrics,
                   m.active, m.installed_at, m.artifact_path, served.lead_days
            FROM model_versions m
            LEFT JOIN LATERAL (
                SELECT array_agg(DISTINCT CAST(f.valid_from AT TIME ZONE :tz AS date)
                                 - CAST(f.issued_at AT TIME ZONE :tz AS date)) AS lead_days
                FROM price_forecasts f, latest
                WHERE f.model_version = m.version AND f.status = 'ok' AND f.issued_at = latest.issued_at
            ) served ON true
            ORDER BY m.active DESC, m.installed_at DESC
            """
        ),
        {"tz": tz},
    )
    return [dict(r._mapping) for r in rows]


def forecast_runs(conn: Connection, since: datetime) -> list[dict]:
    rows = conn.execute(
        text(
            """
            SELECT issued_at, model_version, count(*) AS hours,
                   count(*) FILTER (WHERE status = 'degraded') AS degraded,
                   count(*) FILTER (WHERE status = 'unavailable') AS unavailable,
                   min(valid_from) AS first_hour, max(valid_to) AS last_hour
            FROM price_forecasts WHERE issued_at >= :since
            GROUP BY issued_at, model_version ORDER BY issued_at DESC LIMIT 48
            """
        ),
        {"since": since},
    )
    return [dict(r._mapping) for r in rows]
