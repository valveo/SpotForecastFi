"""Unavailable generation capacity as known at a decision time."""

from __future__ import annotations

from datetime import datetime

from sqlalchemy import Connection, text

# The latest revision of each message created by the decision time is chosen
# first, and only then filtered by status and delivery interval: a newer
# revision that moves an outage elsewhere or cancels it must hide the older one.
# Unavailable = nominal - available, per hour, as a time-weighted mean of the
# periods. Several active messages for the same unit (e.g. a planned and a
# forced outage) overlap rather than add up, so per unit and hour the largest
# one counts. That is exact when the messages cover the same part of the hour.
_QUERY = text(
    """
    WITH latest AS (
        SELECT DISTINCT ON (mrid) id, status, nominal_mw, outage_start, outage_end,
               COALESCE(unit_mrid, mrid) AS unit
        FROM generation_outages
        WHERE area = :area
          AND (CAST(:psr_type AS text) IS NULL OR psr_type = :psr_type)
          AND created_at <= :decision_time
        ORDER BY mrid, revision DESC, created_at DESC
    ),
    active AS (
        SELECT id, nominal_mw, unit FROM latest
        WHERE status = 'active' AND nominal_mw IS NOT NULL
          AND outage_end > :start AND outage_start < :end
    ),
    hours AS (
        SELECT h AS valid_from, h + interval '1 hour' AS valid_to
        FROM generate_series(CAST(:start AS timestamptz), CAST(:end AS timestamptz) - interval '1 hour',
                             interval '1 hour') AS h
    ),
    per_message AS (
        SELECT hours.valid_from, a.unit, a.id,
               SUM(
                   GREATEST(a.nominal_mw - p.available_mw, 0)
                   * EXTRACT(EPOCH FROM LEAST(p.valid_to, hours.valid_to)
                                        - GREATEST(p.valid_from, hours.valid_from))
                   / 3600.0
               ) AS mw
        FROM hours
        JOIN generation_outage_periods p ON p.valid_from < hours.valid_to AND p.valid_to > hours.valid_from
        JOIN active a ON a.id = p.outage_id
        GROUP BY hours.valid_from, a.unit, a.id
    ),
    per_unit AS (
        SELECT valid_from, unit, MAX(mw) AS mw FROM per_message GROUP BY valid_from, unit
    )
    SELECT hours.valid_from, COALESCE(SUM(u.mw), 0) AS unavailable_mw
    FROM hours
    LEFT JOIN per_unit u ON u.valid_from = hours.valid_from
    GROUP BY hours.valid_from
    ORDER BY hours.valid_from
    """
)


def unavailable_capacity(
    conn: Connection,
    decision_time: datetime,
    start: datetime,
    end: datetime,
    area: str = "FI",
    psr_type: str | None = "B14",
) -> list[tuple[datetime, float]]:
    """Hourly unavailable MW between start and end (UTC, whole hours), known at decision_time."""
    rows = conn.execute(
        _QUERY,
        {"area": area, "psr_type": psr_type, "decision_time": decision_time, "start": start, "end": end},
    )
    return [(r.valid_from, float(r.unavailable_mw)) for r in rows]
