"""Store A80 outage revisions. Idempotent: a known (mrid, revision) is skipped."""

from __future__ import annotations

import hashlib
from datetime import datetime

from sqlalchemy import Connection
from sqlalchemy.dialects.postgresql import insert

from spotforecast.collectors.entsoe_outages import OutageRevision
from spotforecast.db.models import GenerationOutage, GenerationOutagePeriod, SourceRun


def store_outages(
    conn: Connection, area: str, revisions: list[OutageRevision], body: bytes, retrieved_at: datetime
) -> int:
    """Returns how many new revisions were stored."""
    run_id = conn.execute(
        insert(SourceRun)
        .values(
            source="entsoe",
            dataset=f"A80:{area}",
            retrieved_at=retrieved_at,
            available_at=retrieved_at,
            availability_basis="retrieved",
            status="ok",
            payload_sha256=hashlib.sha256(body).hexdigest(),
        )
        .on_conflict_do_nothing(constraint="uq_source_runs_fetch")
        .returning(SourceRun.id)
    ).scalar()
    # A document with several TimeSeries shares mrid and revision; keep each unit separately
    # by giving later series a distinct mrid suffix.
    seen: dict[tuple[str, int], int] = {}
    new = 0
    for rev in revisions:
        key = (rev.mrid, rev.revision)
        seen[key] = seen.get(key, 0) + 1
        mrid = rev.mrid if seen[key] == 1 else f"{rev.mrid}#{seen[key]}"
        outage_id = conn.execute(
            insert(GenerationOutage)
            .values(
                mrid=mrid,
                revision=rev.revision,
                created_at=rev.created_at,
                retrieved_at=retrieved_at,
                status=rev.status,
                business_type=rev.business_type,
                area=area,
                psr_type=rev.psr_type,
                unit_mrid=rev.unit_mrid,
                unit_name=rev.unit_name,
                nominal_mw=rev.nominal_mw,
                outage_start=rev.outage_start,
                outage_end=rev.outage_end,
                reason=rev.reason,
                run_id=run_id,
            )
            .on_conflict_do_nothing(constraint="uq_generation_outages_revision")
            .returning(GenerationOutage.id)
        ).scalar()
        if outage_id is None:
            continue
        new += 1
        if rev.periods:
            conn.execute(
                insert(GenerationOutagePeriod).on_conflict_do_nothing(),
                [
                    {
                        "outage_id": outage_id,
                        "valid_from": p.valid_from,
                        "valid_to": p.valid_to,
                        "available_mw": p.available_mw,
                    }
                    for p in rev.periods
                ],
            )
    return new
