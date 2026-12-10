"""Unavailable generation capacity as known at a decision time."""

from __future__ import annotations

from datetime import datetime

from sqlalchemy import Connection, text

# Latest revision of each message created by the decision time; if that
# revision is cancelled or withdrawn the outage does not count. Unavailable =
# nominal - available, per hour, as a time-weighted mean of the periods.
_QUERY = text(
    """
    WITH latest AS (
        SELECT DISTINCT ON (mrid) id, status, nominal_mw
        FROM generation_outages
        WHERE area = :area
          AND (CAST(:psr_type AS text) IS NULL OR psr_type = :psr_type)
          AND created_at <= :decision_time
          AND outage_end > :start AND outage_start < :end
        ORDER BY mrid, revision DESC, created_at DESC
    ),
    hours AS (
        SELECT h AS valid_from, h + interval '1 hour' AS valid_to
        FROM generate_series(CAST(:start AS timestamptz), CAST(:end AS timestamptz) - interval '1 hour',
                             interval '1 hour') AS h
    )
    SELECT hours.valid_from,
           COALESCE(SUM(
               GREATEST(l.nominal_mw - p.available_mw, 0)
               * EXTRACT(EPOCH FROM LEAST(p.valid_to, hours.valid_to)
                                    - GREATEST(p.valid_from, hours.valid_from))
               / 3600.0
           ), 0) AS unavailable_mw
    FROM hours
    LEFT JOIN generation_outage_periods p
           ON p.valid_from < hours.valid_to AND p.valid_to > hours.valid_from
          AND p.outage_id IN (SELECT id FROM latest WHERE status = 'active' AND nominal_mw IS NOT NULL)
    LEFT JOIN latest l ON l.id = p.outage_id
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
